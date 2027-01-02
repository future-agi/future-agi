import { describe, expect, it } from "vitest";
import { resolveColumns } from "src/sections/common/ux/oneview/columnLayout";
import {
  DS_EVALS_COLUMNS,
  DS_EVALS_SURFACE,
  dsEvalsMinWidth,
} from "../dsEvalsLayout";

describe("dataset Summary evals default layout (one view, A1-37)", () => {
  const resolved = resolveColumns(DS_EVALS_COLUMNS, {});
  const visible = resolved.filter((c) => !c.hidden).map((c) => c.id);

  it("opens on Eval · Pass rate · Scored · Errors · Failing rows", () => {
    expect(DS_EVALS_SURFACE).toBe("dsEvals");
    expect(visible).toEqual([
      "name",
      "passRate",
      "scored",
      "errors",
      "failing",
    ]);
  });

  it("offers no Mean or Distribution, which eval-stats never sends", () => {
    const ids = DS_EVALS_COLUMNS.map((c) => c.id);
    expect(ids).not.toContain("mean");
    expect(ids).not.toContain("dist");
    // A layout saved while they were offered still opens.
    const saved = resolveColumns(DS_EVALS_COLUMNS, {
      visible: { mean: true, dist: false },
      order: ["name", "mean", "dist", "errors"],
    });
    expect(saved.map((c) => c.id).sort()).toEqual([...ids].sort());
  });

  it("says that errored rows are not part of the pass rate", () => {
    // functions.py get_pass_fail_stats: passed / (passed + failed).
    const errors = DS_EVALS_COLUMNS.find((c) => c.id === "errors");
    expect(errors.description).toMatch(/not part of the pass rate/);
  });

  it("offers no Version, Dir. or Judge vs human, which no answer holds", () => {
    // functions.py get_pass_fail_stats and get_score_stats: name, id,
    // total_cells and output. AnnotationSummaryResultSerializer: labels,
    // annotators and header.
    expect(resolved.filter((c) => c.hidden)).toEqual([]);
    expect(resolved.find((c) => c.id === "name").locked).toBe(true);
  });

  it("sizes the table to its visible columns (fits 1280 by default)", () => {
    expect(dsEvalsMinWidth(visible)).toBeLessThanOrEqual(900);
    expect(dsEvalsMinWidth(["name", "scored"])).toBeLessThan(
      dsEvalsMinWidth(visible),
    );
  });
});
