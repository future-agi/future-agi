// The Latency and price card draws "Latency per row" only when the histogram
// has bars to draw; otherwise a one-line caption says the spread is absent.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";
import { OpsCard } from "../OpsAgentCards";

const RUN_A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa";
const RUN_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb";

const runs = [RUN_A, RUN_B].map((runId, index) => ({
  run_id: runId,
  label: `#${index + 1}`,
  name: `Prompt ${index + 1}`,
  cost_total: null,
  cost_n: 0,
  cost_expected_n: 2,
}));

const latency = (histogram) => ({
  key: "ops:latency",
  name: "Latency",
  family: "ops",
  higher_is_better: false,
  per_run: [
    { run_id: RUN_A, value: 200, p50: 100, p99: 300, n: 2, expected_n: 2 },
    { run_id: RUN_B, value: 300, p50: 150, p99: 400, n: 2, expected_n: 2 },
  ],
  vs_baseline: [],
  ...(histogram === undefined ? {} : { histogram }),
});

const renderCard = (histogram) =>
  render(
    <OpsCard
      analysis={{ runs, metrics: [latency(histogram)] }}
      baselineId={RUN_A}
      baselineLabel="#1"
    />,
  );

const CAPTION = "Latency spread not recorded";

describe("OpsCard latency per row", () => {
  afterEach(cleanup);

  it.each([
    ["no histogram", undefined],
    ["a null histogram", null],
    ["a histogram without bins", { kind: "numeric", bins: [] }],
    [
      "a histogram whose counts are all zero",
      {
        kind: "numeric",
        bins: [
          { x0: 0, x1: 100, counts: { [RUN_A]: 0, [RUN_B]: 0 } },
          { x0: 100, x1: 200, counts: {} },
        ],
      },
    ],
  ])("hides the empty section for %s", (_label, histogram) => {
    renderCard(histogram);
    expect(screen.getAllByText("Median latency (p50)").length).toBeGreaterThan(
      0,
    );
    expect(screen.queryByText("Latency per row")).not.toBeInTheDocument();
    expect(screen.getByText(CAPTION)).toBeInTheDocument();
  });

  it("draws the section when a bin has rows", () => {
    renderCard({
      kind: "numeric",
      bins: [
        { x0: 0, x1: 100, counts: { [RUN_A]: 1, [RUN_B]: 0 } },
        { x0: 100, x1: 200, counts: { [RUN_A]: 1, [RUN_B]: 2 } },
      ],
    });
    expect(screen.getByText("Latency per row")).toBeInTheDocument();
    expect(screen.queryByText(CAPTION)).not.toBeInTheDocument();
  });
});
