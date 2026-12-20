// Open full results from a leaderboard lands on one run's results grid. The
// grid calls the thing a "run" (the word the leaderboard uses), its score
// cells sit on the same vertical centre as its text cells, and a board's
// columns (Row, Input, three evals, Expected, Output) fit a 1440 px window
// so the last eval column is not cut at the right edge.
import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen } from "src/utils/test-utils";

vi.mock("src/components/iconify", () => ({ default: () => null }));

import { buildResultColumns, OUTPUT_KEY } from "../resultsColumns";
import ScoreCell from "src/sections/common/Metrics/ScoreCell";

afterEach(cleanup);

const RUN = { run_id: "r3", label: "#3", name: "claude-sonnet" };
const METRICS = [
  {
    key: "acc",
    name: "Answer correctness",
    kind: "eval",
    output_type: "pass_fail",
  },
  { key: "help", name: "Helpfulness", kind: "eval", output_type: "score" },
  { key: "lat", name: "Latency", kind: "eval", output_type: "score" },
];
const SUMMARY = {
  runs: [{ run_id: "r3", dataset_version: { number: 1 } }],
  metrics: METRICS,
};
const columns = (boardRun) =>
  buildResultColumns({
    summary: SUMMARY,
    runsById: { r3: RUN },
    boardRun,
  });
const leaves = (cols) => cols.flatMap((c) => (c.children ? c.children : [c]));
// The narrowest a column gets: a fill column its minWidth, else its width.
const narrowest = (col) => (col.flex ? col.minWidth : col.width);

// 1440 px window: 200 px sidebar, page padding, the 44 px select column and
// a scrollbar leave about 1150 px for the result columns.
const GRID_AT_1440 = 1150;

describe("one leaderboard run's results grid", () => {
  it("heads the output column as this run", () => {
    const output = columns(true).find((c) => c.groupId === OUTPUT_KEY);
    expect(output.children[0].headerName).toBe("This run");
  });

  it("fits every column of a three-eval board in a 1440 px window", () => {
    const all = leaves(columns(true));
    expect(all.map((c) => c.colId)).toEqual(
      expect.arrayContaining(["row", "input", "expected"]),
    );
    const total = all.reduce((sum, c) => sum + narrowest(c), 0);
    expect(total).toBeLessThanOrEqual(GRID_AT_1440);
  });

  it("lets Expected and Output take the room a wide window leaves", () => {
    const all = leaves(columns(true));
    const expected = all.find((c) => c.colId === "expected");
    const output = all.find((c) => c.headerName === "This run");
    expect(expected.flex).toBeGreaterThan(0);
    expect(output.flex).toBeGreaterThan(0);
  });

  it("keeps the fixed column widths of every other results view", () => {
    const all = leaves(columns(false));
    expect(all.some((c) => c.flex)).toBe(false);
    expect(all.find((c) => c.colId === "input").width).toBe(280);
  });
});

describe("a score cell in the results grid", () => {
  it("sits on the row's vertical centre, like the text cells", () => {
    render(<ScoreCell def={METRICS[0]} value={1} display="Pass" />);
    const text = screen.getByText("Pass");
    const cell = text.closest("div").parentElement;
    const css = [...document.querySelectorAll("style")]
      .map((s) => s.textContent)
      .join("\n");
    const rule = [...cell.classList]
      .map((cls) => css.match(new RegExp(`\\.${cls}\\{[^}]*\\}`))?.[0])
      .find(Boolean);
    expect(rule).toMatch(/justify-content:safe center/);
  });
});
