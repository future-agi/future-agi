// Compare Summary, round 5: human metric names from one shared helper, one
// column grid, a low-sample label that says what it means, no bare dashes,
// and a size-limit error that leads with the way out.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, fireEvent, screen, within } from "src/utils/test-utils";
import { humanMetricName } from "src/sections/common/Leaderboards/metricDisplay";
import { LOW_SAMPLE_N } from "src/sections/common/Metrics/metricFormat";
import {
  RUN_A,
  RUN_B,
  analysisRead,
  hooks,
  httpFailure,
  idleStats,
  metric,
  renderSummary,
  setPhone,
  state,
} from "./round3Fixtures";

vi.mock("src/api/develop/analysis", async (importOriginal) => ({
  ...(await importOriginal()),
  useRunAnalysis: (...args) => hooks.analysis(...args),
}));
vi.mock("src/api/develop/experiment-stats", async (importOriginal) => ({
  ...(await importOriginal()),
  useExperimentStats: (...args) => hooks.stats(...args),
}));

const M1 = "55555555-5555-4555-8555-555555555551";
const M2 = "55555555-5555-4555-8555-555555555552";
const ready = (extra = {}) =>
  state({
    data: analysisRead({
      metrics: [
        metric(M1, "answer_correctness", { [RUN_A]: 0.8, [RUN_B]: 0.9 }),
        metric(
          M2,
          "latency_ms",
          { [RUN_A]: 120, [RUN_B]: 90 },
          {
            higher_is_better: false,
          },
        ),
      ],
      ...extra,
    }),
  });

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("one shared metric name helper", () => {
  it("turns an id-shaped name into words and keeps a written name", () => {
    expect(humanMetricName("answer_correctness")).toBe("Answer correctness");
    expect(humanMetricName("latency_ms")).toBe("Latency");
    expect(humanMetricName("avgTokens")).toBe("Avg tokens");
    expect(humanMetricName("Answer correctness")).toBe("Answer correctness");
    expect(humanMetricName("output-check")).toBe("output-check");
    expect(humanMetricName("helpfulness")).toBe("Helpfulness");
  });
});

describe("compare Summary metric names", () => {
  it("shows human names in the card headings and their labels", () => {
    ready();
    renderSummary();
    expect(
      screen.getByRole("heading", { level: 2, name: "Answer correctness" }),
    ).toBeVisible();
    expect(
      screen.getByRole("heading", { level: 2, name: "Latency" }),
    ).toBeVisible();
    expect(
      screen.getByRole("region", { name: "Metric Answer correctness" }),
    ).toBeInTheDocument();
  });

  it("shows no raw metric id anywhere on the page", () => {
    ready();
    const { container } = renderSummary();
    expect(container).not.toHaveTextContent(/answer_correctness|latency_ms/);
  });
});

describe("compare Summary column grid", () => {
  it("gives every metric table the same fixed columns, numbers right-aligned", () => {
    ready();
    renderSummary();
    const tables = screen.getAllByRole("table", { name: /^Values for / });
    expect(tables).toHaveLength(2);
    const widths = (t) =>
      [...t.querySelectorAll("col")].map((c) => c.style.width);
    expect(widths(tables[0])).toHaveLength(4);
    expect(widths(tables[1])).toEqual(widths(tables[0]));
    tables.forEach((t) => {
      expect(getComputedStyle(t).tableLayout).toBe("fixed");
      const headers = within(t).getAllByRole("columnheader");
      headers
        .slice(1)
        .forEach((h) => expect(h).toHaveStyle({ textAlign: "right" }));
      const cells = within(t).getAllByRole("row")[1].querySelectorAll("td");
      [...cells].slice(1).forEach((c) => {
        expect(c).toHaveStyle({ textAlign: "right" });
        expect(getComputedStyle(c).fontVariantNumeric).toBe("tabular-nums");
      });
    });
  });
});

describe("compare Summary low sample", () => {
  it("says what low sample means and what the limit is, and drops it above the limit", () => {
    const low = metric(M1, "answer_correctness", {
      [RUN_A]: 0.8,
      [RUN_B]: 0.9,
    });
    const other = metric(M2, "helpfulness", { [RUN_A]: 0.5, [RUN_B]: 0.6 });
    other.vs_baseline[0].n = LOW_SAMPLE_N;
    low.vs_baseline[0].n = LOW_SAMPLE_N - 1;
    state({ data: analysisRead({ metrics: [low, other] }) });
    const first = renderSummary();
    expect(
      screen.getByText(`low sample (under ${LOW_SAMPLE_N} trials)`),
    ).toBeVisible();
    first.unmount();
    low.vs_baseline[0].n = LOW_SAMPLE_N;
    state({ data: analysisRead({ metrics: [low, other] }) });
    renderSummary();
    expect(screen.queryByText(/low sample/)).toBeNull();
  });
});

describe("compare Summary no bare dashes", () => {
  const opsMetric = (key, name, per_run) => ({
    key,
    name,
    family: "ops",
    aggregation: "assessed_trial_mean",
    denominator_unit: "example_trial",
    higher_is_better: false,
    pass_threshold: null,
    per_run,
    vs_baseline: [],
  });
  const withOps = (tokens) => {
    const ops = [
      opsMetric("ops:latency", "Latency", [
        { run_id: RUN_A, value: 200, p50: 100, p99: null, n: 2, expected_n: 2 },
        { run_id: RUN_B, value: 300, p50: 150, p99: null, n: 2, expected_n: 2 },
      ]),
      ...(tokens
        ? [
            opsMetric("ops:tokens", "Tokens", [
              { run_id: RUN_A, value: 40, n: 2, expected_n: 2 },
              { run_id: RUN_B, value: null, n: 0, expected_n: 2 },
            ]),
          ]
        : []),
    ];
    const data = analysisRead({ metrics: [] });
    state({
      data: {
        ...data,
        ops,
        availability: {
          ...data.availability,
          ops: { state: "available", reason: null },
        },
      },
    });
  };

  it("says Not recorded where a run has no value", () => {
    withOps(true);
    renderSummary();
    const card = screen.getByText("Median latency (p50)").closest("table");
    expect(card).toHaveTextContent("Not recorded");
    expect(within(card).queryByText("—")).toBeNull();
  });

  it("hides the tokens column when no run recorded tokens", () => {
    withOps(false);
    renderSummary();
    const card = screen.getByText("Median latency (p50)").closest("table");
    expect(within(card).queryByText("Tokens / row")).toBeNull();
  });
});

describe("compare Summary too large to compare", () => {
  const tooLarge = () =>
    state({
      isError: true,
      error: httpFailure(
        503,
        "Complete analysis exceeds the S1 work bound; narrow the run set.",
      ),
    });

  it("leads with Compare fewer runs as the main action and Retry quietly", () => {
    tooLarge();
    renderSummary({ onCompareFewer: vi.fn() });
    const alert = screen.getByRole("alert");
    const fewer = within(alert).getByRole("button", {
      name: "Compare fewer runs",
    });
    const retry = within(alert).getByRole("button", { name: "Retry" });
    expect(fewer.className).toMatch(/MuiButton-contained/);
    expect(retry.className).toMatch(/MuiButton-text/);
  });

  it("does not call a size limit Error 503", () => {
    tooLarge();
    renderSummary({ onCompareFewer: vi.fn() });
    expect(screen.getByRole("alert")).not.toHaveTextContent("Error 503");
  });

  it("still shows the status for a real server error", () => {
    state({ isError: true, error: httpFailure(500, "boom") });
    renderSummary();
    expect(screen.getByRole("alert")).toHaveTextContent("Error 500");
    fireEvent.click(screen.getByRole("button", { name: "Retry" }));
  });
});

describe("compare Summary shared-evaluations banner", () => {
  it("names a missing evaluation in words, not by its id", () => {
    state({
      data: analysisRead({
        metrics: [
          metric(M1, "answer_correctness", { [RUN_A]: 0.8, [RUN_B]: 0.9 }),
        ],
        unshared: [{ name: "latency_ms", missing_run_ids: [RUN_A] }],
      }),
    });
    renderSummary();
    const note = screen.getByText(/shared evaluation/);
    expect(note).toHaveTextContent("Latency is missing on");
    expect(note).not.toHaveTextContent("latency_ms");
  });
});
