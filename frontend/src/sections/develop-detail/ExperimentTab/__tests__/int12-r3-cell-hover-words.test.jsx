// Hovering a number in the Experiments tab's headline columns opens one
// tooltip, in the column's own words (row, Median time, Success rate), with
// the small-sample line as its last line instead of a second tooltip.
import React from "react";
import { afterEach, describe, expect, it } from "vitest";
import { cleanup, render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import { withLowSample } from "../withLowSample";
import { CostPerTaskCell, TimePerTaskCell } from "../LeaderboardSummaryCells";
import { bestLikeForLike } from "../leaderboardHeadline";
import { SUCCESS_RULE_TEXT } from "src/sections/common/Runs/successRule";

afterEach(cleanup);

const run = {
  run_id: "r1",
  label: "#1",
  name: "r1",
  status: "Completed",
  listed: true,
  experiment_id: "exp-1",
  progress: { done: 20, total: 20 },
  metrics: { cost_usd: 0.032, latency_p50_s: 1.3 },
};
const context = {
  numbers: null,
  baselineRun: null,
  baselineId: null,
  baselineLabel: null,
  showDeltas: false,
  allRuns: [run],
};
const mount = (Cell) => {
  const Wrapped = withLowSample(Cell);
  render(
    <Wrapped node={{ group: false, data: run }} data={run} context={context} />,
  );
};

describe("hovering a run's number in the headline columns", () => {
  it("opens one tooltip that prices per row and ends with the sample size", async () => {
    mount(CostPerTaskCell);
    await userEvent.hover(screen.getByText("$0.0016"));
    await waitFor(() => expect(screen.getAllByRole("tooltip")).toHaveLength(1));
    const tip = screen.getByRole("tooltip");
    expect(tip).toHaveTextContent("$0.0016 per row = $0.032 total ÷ 20 rows");
    expect(tip).toHaveTextContent(
      "n=20 rows, fewer than 30, so treat this number as rough",
    );
    expect(tip.textContent).not.toMatch(/\btasks?\b/);
  });

  it("names the time column Median time in its one tooltip", async () => {
    mount(TimePerTaskCell);
    await userEvent.hover(screen.getByText("1.3 s"));
    await waitFor(() => expect(screen.getAllByRole("tooltip")).toHaveLength(1));
    const tip = screen.getByRole("tooltip");
    expect(tip).toHaveTextContent("Median time 1.3 s");
    expect(tip).toHaveTextContent("n=20 rows, fewer than 30");
    expect(tip.textContent).not.toMatch(/p50|per task/);
  });
});

describe("the Success rate rule", () => {
  it("is said in plain words, without pass@1", () => {
    expect(SUCCESS_RULE_TEXT).not.toMatch(/pass@1|counted tries/);
    expect(SUCCESS_RULE_TEXT).toMatch(/^Success rate = /);
  });

  it("names Best by success rate over rows", () => {
    const rateOf = () => ({ rate: 0.9 });
    const scored = { ...run, success_rate: { passed: 18, total: 20 } };
    const best = bestLikeForLike([scored], rateOf, scored);
    expect(best.rule).toMatch(/success rate/);
    expect(best.rule).not.toMatch(/pass@1|\btasks\b/);
    const loose = bestLikeForLike([scored], rateOf, null);
    expect(loose.rule).not.toMatch(/pass@1/);
  });
});
