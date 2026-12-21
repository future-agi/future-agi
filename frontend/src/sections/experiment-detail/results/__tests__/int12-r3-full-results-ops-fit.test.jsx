// Open full results from a leaderboard: a board run shows its Wall time and
// Cost columns by default (system metrics ops:latency and ops:cost). With
// them, every column (Row, Input, three evals, Expected, Output, Wall time,
// Cost) still fits a 1440 px window, so the last column's header is whole.
import { describe, expect, it, vi } from "vitest";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import { buildResultColumns } from "../resultsColumns";

const RUN = { run_id: "r3", label: "#3", name: "claude-sonnet" };
const SUMMARY = {
  runs: [{ run_id: "r3", dataset_version: { number: 1 } }],
  metrics: [
    {
      key: "acc",
      name: "Answer correctness",
      kind: "eval",
      output_type: "pass_fail",
    },
    { key: "faith", name: "Faithfulness", kind: "eval", output_type: "score" },
    { key: "help", name: "Helpfulness", kind: "eval", output_type: "score" },
  ],
  system_metrics: [
    { key: "ops:latency", name: "Latency", kind: "system" },
    { key: "ops:cost", name: "Cost", kind: "system" },
  ],
};
const columns = (boardRun) =>
  buildResultColumns({ summary: SUMMARY, runsById: { r3: RUN }, boardRun });
const leaves = (cols) => cols.flatMap((c) => (c.children ? c.children : [c]));
const narrowest = (col) => (col.flex ? col.minWidth : col.width);
// 1440 px window: sidebar, page padding, select column and scrollbar leave
// about 1150 px for the result columns.
const GRID_AT_1440 = 1150;

describe("one leaderboard run's results grid with its Wall time and spend columns", () => {
  it("shows Wall time and the spend column by default", () => {
    const names = columns(true).map((c) => c.headerName);
    expect(names).toEqual(expect.arrayContaining(["Wall time", "Cost"]));
  });

  it("fits every column, the last header included, in a 1440 px window", () => {
    const all = leaves(columns(true));
    expect(all).toHaveLength(9);
    const total = all.reduce((sum, c) => sum + narrowest(c), 0);
    expect(total).toBeLessThanOrEqual(GRID_AT_1440);
  });

  it("gives each eval, Wall time and spend header room for its words", () => {
    const all = leaves(columns(true));
    // About 8 px a character at 13 px, plus the cell's padding and icon.
    const room = (name) => name.length * 8 + 24;
    ["Helpfulness", "Faithfulness", "Wall time", "Cost"].forEach((name) => {
      const col = all.find((c) => c.headerName === name);
      expect(narrowest(col)).toBeGreaterThanOrEqual(room(name));
    });
  });

  it("keeps the fixed widths of every other results view", () => {
    const all = leaves(columns(false));
    expect(all.find((c) => c.headerName.startsWith("Wall time")).width).toBe(
      204,
    );
    expect(all.find((c) => c.headerName.startsWith("Helpfulness")).width).toBe(
      224,
    );
  });
});
