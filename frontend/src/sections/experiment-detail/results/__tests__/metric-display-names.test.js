// The results grid a leaderboard's "Open full results" lands on named its
// columns by the raw metric names (`answer_correctness`, `latency_ms`). Its
// headers, Columns panel and Columns menu use the names the leaderboard and
// the Summary tab show.
import { describe, expect, it } from "vitest";
import {
  buildResultColumns,
  columnMenuEntries,
  metricShownName,
  resultsColumnCatalog,
} from "../resultsColumns";

const RUN = "run-1";
const summary = {
  runs: [{ run_id: RUN, label: "#3" }],
  metrics: [
    {
      key: "metric-correctness",
      name: "answer_correctness",
      kind: "eval",
      output_type: "score",
      higher_is_better: true,
    },
    {
      key: "metric-latency",
      name: "latency_ms",
      kind: "eval",
      output_type: "score",
      higher_is_better: false,
    },
    {
      key: "metric-tone",
      name: "Tone of voice",
      kind: "eval",
      output_type: "pass_fail",
      higher_is_better: true,
    },
  ],
  human_metrics: [],
  system_metrics: [{ key: "ops:latency", name: "Latency", kind: "system" }],
  aggregates: {},
};
const groups = () =>
  buildResultColumns({
    summary,
    baselineId: RUN,
    runsById: { [RUN]: summary.runs[0] },
  });
const group = (key) => groups().find((g) => g.groupId === key);

describe("metric names on the results grid", () => {
  it("reads id-shaped names as words", () => {
    expect(metricShownName(summary.metrics[0])).toBe("Answer correctness");
    expect(metricShownName(summary.metrics[1])).toBe("Latency");
    expect(metricShownName(summary.metrics[2])).toBe("Tone of voice");
  });

  it("names each column group in words", () => {
    expect(group("metric-correctness").headerName).toBe("Answer correctness");
    expect(
      group("metric-correctness").headerGroupComponentParams.resultGroup.name,
    ).toBe("Answer correctness");
    expect(group("metric-latency").headerName).toBe("Latency");
    expect(group("metric-tone").headerName).toBe("Tone of voice");
    expect(group("ops:latency").headerName).toBe("Wall time");
    const text = JSON.stringify(
      groups().map((g) => [g.headerName, g.children?.map((c) => c.headerName)]),
    );
    expect(text).not.toContain("answer_correctness");
    expect(text).not.toContain("latency_ms");
  });

  it("gives the latency column a time def, not a score", () => {
    const child = group("metric-latency").children[0];
    expect(child.headerComponentParams.def.output_type).toBe("ms");
    const score = group("metric-correctness").children[0];
    expect(score.headerComponentParams.def.output_type).toBe("score");
  });

  it("uses the same names in the Columns panel and menu", () => {
    const labels = Object.fromEntries(
      resultsColumnCatalog(summary, {}).map((c) => [c.id, c.label]),
    );
    expect(labels["metric-correctness"]).toBe("Answer correctness");
    expect(labels["metric-latency"]).toBe("Latency");
    const menu = columnMenuEntries(summary).perRun.map((e) => e.label);
    expect(menu).toContain("Answer correctness");
    expect(menu).not.toContain("answer_correctness");
  });
});
