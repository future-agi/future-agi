import { describe, expect, it, vi } from "vitest";
import { resolveColumns } from "src/sections/common/ux/oneview/columnLayout";
import {
  buildResultColumns,
  resultsColumnCatalog,
  scorePinFor,
} from "../resultsColumns";

vi.mock("src/components/iconify", () => ({ default: () => null }));

const run = { run_id: "r3", label: "#3" };
const summary = {
  runs: [run],
  metrics: [
    { key: "acc", name: "Answer correctness", output_type: "pass_fail" },
    { key: "faith", name: "Faithfulness", output_type: "score" },
    { key: "help", name: "Helpfulness", output_type: "score" },
  ],
  system_metrics: [
    { key: "ops:latency", name: "Latency", kind: "system" },
    { key: "ops:cost", name: "Cost", kind: "system" },
  ],
};
const primaryKey = "acc";
const scorePin = scorePinFor(summary, { gridWidth: 1440 - 240, primaryKey });
const catalog = resultsColumnCatalog(summary, { primaryKey, scorePin });
const leaves = (boardRun, prefs = {}) =>
  buildResultColumns({
    summary,
    runsById: { r3: run },
    layout: resolveColumns(catalog, prefs),
    boardRun,
  }).flatMap((col) => col.children ?? [col]);

// Rail, page padding, grid border and a non-overlay scrollbar.
const gridViewport = 1440 - 200 - 24 - 2 - 8;
const checkboxWidth = 44;

describe("leaderboard run results with the primary score pinned", () => {
  it("fits the full trailing column with both operational metrics visible", () => {
    const columns = leaves(true);
    expect(columns).toHaveLength(9);
    expect(columns.at(-2).headerName).toBe("Wall time");
    expect(columns.at(-1).headerName).toBe("Cost");
    expect(columns.find((col) => col.colId === "acc|r3").pinned).toBe("left");
    const contentWidth = columns.reduce(
      (sum, col) => sum + (col.flex ? col.minWidth : col.width),
      checkboxWidth,
    );
    expect(contentWidth).toBeLessThanOrEqual(gridViewport);
  });

  it("honors an explicit score width and leaves the other views unchanged", () => {
    const score = (columns) => columns.find((col) => col.colId === "acc|r3");
    expect(score(leaves(true, { widths: { acc: 192 } })).width).toBe(192);
    expect(score(leaves(false)).width).toBe(172);
  });
});
