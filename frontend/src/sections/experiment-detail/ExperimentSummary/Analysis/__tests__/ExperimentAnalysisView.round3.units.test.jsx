// Compare Summary, round 3: every value and difference carries its unit and
// follows one number rule.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { cleanup, screen, within } from "src/utils/test-utils";
import {
  RUN_A,
  RUN_B,
  RUN_C,
  analysisRead,
  hooks,
  idleStats,
  metric,
  renderSummary,
  run,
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

const RUNS = [
  run(RUN_A, "#1", "Slow run"),
  run(RUN_B, "#2", "Fast run"),
  run(RUN_C, "#3", "Mid run"),
];
const latency = () =>
  metric(
    "latency",
    "latency_ms",
    { [RUN_A]: 1192.95, [RUN_B]: 940.1, [RUN_C]: 1010.4 },
    { higher_is_better: false },
  );

beforeEach(() => {
  vi.clearAllMocks();
  setPhone(false);
  idleStats();
});
afterEach(cleanup);

describe("compare Summary units", () => {
  it("shows a latency evaluation in ms with one precision", () => {
    state({ data: analysisRead({ runs: RUNS, metrics: [latency()] }) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    const card = screen.getByRole("region", { name: "Metric Latency" });
    const table = within(card).getByRole("table");
    expect(within(table).getByText("1,193 ms")).toBeVisible();
    expect(within(table).getByText("940 ms")).toBeVisible();
    expect(within(table).getByText("1,010 ms")).toBeVisible();
    expect(table).not.toHaveTextContent("1192.95");
  });

  it("shows a difference as its value and its percent of the baseline", () => {
    state({ data: analysisRead({ runs: RUNS, metrics: [latency()] }) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    const card = screen.getByRole("region", { name: "Metric Latency" });
    expect(within(card).getByText("−253 ms (−21%)")).toBeVisible();
    expect(within(card).getByText("−183 ms (−15%)")).toBeVisible();
  });

  it("uses a declared unit when the read carries one", () => {
    const m = metric("t", "response_time", { [RUN_A]: 2.5, [RUN_B]: 2 });
    m.unit = "s";
    state({ data: analysisRead({ metrics: [m] }) });
    renderSummary();
    const card = screen.getByRole("region", { name: "Metric Response time" });
    expect(within(card).getByText("2.5 s")).toBeVisible();
    expect(within(card).getByText("2.0 s")).toBeVisible();
  });

  it("keeps the same decimals for every value of a score", () => {
    const m = metric("h", "helpfulness", { [RUN_A]: 0.81, [RUN_B]: 0.76 });
    state({ data: analysisRead({ metrics: [m] }) });
    renderSummary();
    const card = screen.getByRole("region", { name: "Metric Helpfulness" });
    expect(within(card).getByText("0.81")).toBeVisible();
    expect(within(card).getByText("0.76")).toBeVisible();
    expect(within(card).getByText("−0.05 (−6%)")).toBeVisible();
  });

  it("gives a large unitless number three significant digits at most", () => {
    const m = metric("n", "tokens_used", { [RUN_A]: 1234.5, [RUN_B]: 987.65 });
    state({ data: analysisRead({ metrics: [m] }) });
    renderSummary();
    const card = screen.getByRole("region", { name: "Metric Tokens used" });
    expect(within(card).getByText("1,235")).toBeVisible();
    expect(within(card).getByText("988")).toBeVisible();
  });

  it("keeps a pass rate in percent and its difference in points", () => {
    const m = metric(
      "p",
      "answer_correctness",
      { [RUN_A]: 0.9, [RUN_B]: 0.85 },
      { pass_threshold: 0.5 },
    );
    state({ data: analysisRead({ metrics: [m] }) });
    renderSummary();
    const card = screen.getByRole("region", {
      name: "Metric Answer correctness",
    });
    expect(within(card).getByText("90.0%")).toBeVisible();
    expect(within(card).getByText("−5.0 pts")).toBeVisible();
  });

  it("shows the same units on the phone cards", () => {
    setPhone(true);
    state({ data: analysisRead({ runs: RUNS, metrics: [latency()] }) });
    renderSummary({ runIds: [RUN_A, RUN_B, RUN_C] });
    const card = screen.getByRole("region", { name: "Metric Latency" });
    expect(within(card).getByText("1,193 ms")).toBeVisible();
    expect(within(card).getByText("−253 ms (−21%)")).toBeVisible();
  });
});
